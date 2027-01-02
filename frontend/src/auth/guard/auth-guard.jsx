import React from "react";
import PropTypes from "prop-types";
import { useState, useEffect, useCallback, useRef } from "react";

import { paths } from "src/routes/paths";
import { useRouter } from "src/routes/hooks";

import { SplashScreen } from "src/components/loading-screen";

import ServiceUnavailable from "./service-unavailable";
import TooManyRequests from "./too-many-requests";
import { useAuthContext } from "../hooks";
import { useOrganization } from "src/contexts/OrganizationContext";
// Ad-platform signup conversions are disabled; Google Analytics loads from
// src/utils/googleAnalytics.js. To restore them, uncomment these imports and
// the calls below (see src/utils/googleAds.js).
// import { trackSignupConversion } from "src/utils/googleAds";
// import { trackRedditSignup } from "src/utils/redditAds";
// import { trackTwitterSignup } from "src/utils/twitterAds";
import { ROLES } from "src/utils/rolePermissionMapping";
import {
  useDeploymentMode,
  usePostLoginPath,
} from "src/hooks/useDeploymentMode";
import {
  PRODUCT,
  isOmegaLandingAvailable,
  readLastProduct,
  resolveSectionLandingPath,
} from "src/sections/omega/shell/products";
import {
  consumeStoredReturnTo,
  isFalconRoute,
  resolvePostLoginTarget,
} from "src/utils/postLoginTarget";
import { useSnackbar } from "src/components/snackbar";
import { claimPendingAwsMarketplaceLink } from "../aws-marketplace-link";
import { redeemSsoHandoff, replaceLocationWithout } from "../saml-bootstrap";
import {
  gatedHomePath,
  isGatedAllowedPath,
  isOrgSetupPending,
  isWaitlistGated,
  orgSetupPath,
} from "src/auth/waitlist";

// ----------------------------------------------------------------------

const loginPaths = {
  jwt: paths.auth.jwt.login,
};

const LEGACY_TOKEN_PARAMS = ["access_token", "refresh_token", "sso_token", "sso_code"];
// Sign-in handoff parameters can arrive in the URL fragment or the query
// string; both are cleared once read. A bearer sso_token is never honoured here
// (only the one-time sso_code is redeemed; src/auth/saml-bootstrap.js decides
// about a token before the app renders), but a stale one is still scrubbed.
const SSO_URL_PARAMS = ["sso_code", "sso_token", "is_new_user"];

function readHandoffParam(hashParams, queryParams, name) {
  return hashParams.get(name) ?? queryParams.get(name);
}

function normalizeRoutePathname(pathname = "") {
  if (!pathname || pathname === "/") return "/";
  return pathname.replace(/\/+$/, "") || "/";
}

function parseInAppTarget(target) {
  try {
    const parsed = new URL(target, window.location.origin);
    return {
      pathname: normalizeRoutePathname(parsed.pathname),
      href: `${parsed.pathname}${parsed.search}${parsed.hash}`,
    };
  } catch {
    return {
      pathname: normalizeRoutePathname(target),
      href: target,
    };
  }
}

// ----------------------------------------------------------------------

export default function AuthGuard({ children }) {
  const { loading, startupWait, startupUnavailable, retryStartup, initialize } =
    useAuthContext();

  // The server refused the start-up read with 429 and it is asked again after
  // the wait (src/auth/startup-wait.js): say so instead of a splash without end.
  if (loading && startupWait) return <TooManyRequests waitMs={startupWait} />;

  // Transient 5xx or network error during start-up: explain and retry instead
  // of staying on the loading splash forever.
  if (loading && startupUnavailable) {
    return (
      <ServiceUnavailable
        waitMs={startupUnavailable.waitMs}
        retrying={startupUnavailable.retrying}
        onRetry={retryStartup || initialize}
      />
    );
  }

  return <>{loading ? <SplashScreen /> : <Container> {children}</Container>}</>;
}

AuthGuard.propTypes = {
  children: PropTypes.node,
};

// ----------------------------------------------------------------------

function Container({ children }) {
  const router = useRouter();

  const { authenticated, method, user, initialize } = useAuthContext();
  const { isOSS } = useDeploymentMode();
  const postLoginPath = usePostLoginPath();
  const { enqueueSnackbar } = useSnackbar();

  // Skip the splash frame only on the org-setup page, where every branch of
  // check() ends in setChecked(true) (gated and org-setup-pending users are
  // both allowed there). Elsewhere the splash holds until check() has run, so
  // gate redirects happen first and pages mount after the org and workspace
  // providers have set their request headers.
  const [checked, setChecked] = useState(() => {
    if (!authenticated) return false;
    if (window.location.pathname !== paths.auth?.jwt?.setup_org) return false;
    try {
      return (
        sessionStorage.getItem("fai_saml_next") === null &&
        sessionStorage.getItem("fai_oauth_handoff") === null
      );
    } catch {
      return false;
    }
  });
  const hydrateAttempted = useRef(false);
  const handoffAttempted = useRef(false);

  const {
    currentOrganizationName,
    currentOrganizationDisplayName,
    isReady: isOrgReady,
  } = useOrganization();

  // Re-runs check() on gate changes only; "" for users neither gated nor pending.
  const gateKey = isWaitlistGated(user)
    ? `${user.waitlist_status}:${user.profiling_step}`
    : isOrgSetupPending(user)
      ? "org"
      : "";

  const check = useCallback(() => {
    const hashParams = new URLSearchParams(
      (window.location.hash || "").replace(/^#/, ""),
    );
    const queryParams = new URLSearchParams(window.location.search);
    // AWS Marketplace launches no longer put access/refresh tokens in the
    // URL; they arrive at sign-in with a link code (see aws-marketplace-link).
    const ssoCode = readHandoffParam(hashParams, queryParams, "sso_code");
    const handoffKind =
      readHandoffParam(hashParams, queryParams, "auth") === "saml"
        ? "saml"
        : "sso";
    const isNewOAuthUser =
      readHandoffParam(hashParams, queryParams, "is_new_user") === "true";

    if (!authenticated) {
      if (ssoCode) {
        if (handoffAttempted.current) return;
        handoffAttempted.current = true;
        replaceLocationWithout(SSO_URL_PARAMS);
        redeemSsoHandoff(ssoCode, handoffKind)
          .then(() => {
            if (isNewOAuthUser) {
              localStorage.setItem("isNewOAuthSignup", "1");
              localStorage.setItem("isNewOAuthSignupAt", String(Date.now()));
            }
            const returnTo = consumeStoredReturnTo({ isOSS });
            if (returnTo) {
              localStorage.setItem("initial-render", "done");
              window.location.href = returnTo;
            } else {
              window.location.href = window.location.pathname;
            }
          })
          .catch(() => {
            localStorage.removeItem("redirectUrl");
            const fallbackParams = new URLSearchParams(window.location.search);
            ["auth", "next", "is_new_user", ...LEGACY_TOKEN_PARAMS].forEach(
              (name) => fallbackParams.delete(name),
            );
            const rest = fallbackParams.toString();
            const returnPath =
              window.location.pathname + (rest ? `?${rest}` : "");
            const searchParams = new URLSearchParams({
              returnTo: returnPath,
            }).toString();
            const loginPath = loginPaths[method];
            const skipReturnTo =
              isOSS && isFalconRoute(window.location.pathname);
            router.replace(
              skipReturnTo ? loginPath : `${loginPath}?${searchParams}`,
            );
          });
        return;
      }

      const existingToken = localStorage.getItem("accessToken");
      if (existingToken && !hydrateAttempted.current) {
        hydrateAttempted.current = true;
        initialize();
        return;
      }

      // An old marketplace link can still carry access/refresh tokens; they
      // are never copied into the return path that sign-in stores.
      const returnParams = new URLSearchParams(window.location.search);
      let parameters = window.location.search;
      if (LEGACY_TOKEN_PARAMS.some((name) => returnParams.has(name))) {
        LEGACY_TOKEN_PARAMS.forEach((name) => returnParams.delete(name));
        const rest = returnParams.toString();
        parameters = rest ? `?${rest}` : "";
      }
      const searchParams = new URLSearchParams({
        returnTo: window.location.pathname + parameters,
      }).toString();

      const loginPath = loginPaths[method];

      // Self-hosted builds have no Falcon AI page to come back to.
      const skipReturnTo = isOSS && isFalconRoute(window.location.pathname);
      const href = skipReturnTo ? loginPath : `${loginPath}?${searchParams}`;

      router.replace(href);
    } else {
      const rawHere = `${window.location.pathname}${window.location.search}${window.location.hash}`;
      replaceLocationWithout(SSO_URL_PARAMS);
      const pathname = window.location.pathname;
      const currentPathname = normalizeRoutePathname(pathname);
      const replaceOrSettle = (target) => {
        const parsedTarget = parseInAppTarget(target);
        if (parsedTarget.href === rawHere) {
          setChecked(true);
          return;
        }
        router.replace(target);
        // React Router's useNavigate() stays referentially stable when only
        // query, hash, or trailing slash changes on the same pathname, so
        // check() will not re-run; settle checked here so AuthGuard never
        // hangs on the splash screen.
        if (parsedTarget.pathname === currentPathname) {
          setChecked(true);
        }
      };
      if (isWaitlistGated(user)) {
        if (!isGatedAllowedPath(pathname)) {
          // Splash stays up; fai_saml_next and redirectUrl stay for after grant.
          router.replace(gatedHomePath(user));
          return;
        }
        setChecked(true);
        return;
      }
      if (isOrgSetupPending(user) && !pathname.startsWith("/mcp/")) {
        // Granted (or gate off) but org setup not submitted yet.
        if (pathname !== paths.auth.jwt.setup_org) {
          router.replace(orgSetupPath());
          return;
        }
        setChecked(true);
        return;
      }
      const storedSamlNext = sessionStorage.getItem("fai_saml_next");
      if (storedSamlNext !== null) {
        sessionStorage.removeItem("fai_saml_next");
        const samlNext = resolvePostLoginTarget(storedSamlNext, { isOSS });
        if (samlNext) {
          const rememberedProduct = readLastProduct(user?.id);
          if (
            samlNext === "/dashboard/develop" &&
            (rememberedProduct === PRODUCT.AI_GATEWAY ||
              rememberedProduct === PRODUCT.OMEGA_CONSOLE)
          ) {
            const sectionTarget = resolveSectionLandingPath({
              isOSS,
              userId: user?.id,
              omegaEnabled: isOmegaLandingAvailable(),
            });
            try {
              localStorage.setItem("initial-render", "done");
            } catch {
              /* ignore storage errors */
            }
            replaceOrSettle(sectionTarget);
            return;
          }
          replaceOrSettle(samlNext);
          return;
        }
      }
      const hasOAuthHandoff = sessionStorage.getItem("fai_oauth_handoff");
      if (hasOAuthHandoff !== null) {
        sessionStorage.removeItem("fai_oauth_handoff");
        const returnTo = consumeStoredReturnTo({ isOSS });
        if (returnTo) {
          try {
            localStorage.setItem("initial-render", "done");
          } catch {
            /* ignore storage errors */
          }
          replaceOrSettle(returnTo);
          return;
        }
        const rememberedProduct = readLastProduct(user?.id);
        const isOAuthDefaultPath =
          currentPathname === "/" ||
          currentPathname === "/dashboard" ||
          currentPathname === "/dashboard/develop";
        if (
          isOAuthDefaultPath &&
          (rememberedProduct === PRODUCT.AI_GATEWAY ||
            rememberedProduct === PRODUCT.OMEGA_CONSOLE)
        ) {
          const sectionTarget = resolveSectionLandingPath({
            isOSS,
            userId: user?.id,
            omegaEnabled: isOmegaLandingAvailable(),
          });
          try {
            localStorage.setItem("initial-render", "done");
          } catch {
            /* ignore storage errors */
          }
          replaceOrSettle(sectionTarget);
          return;
        }
      }
      setChecked(true);
    }
    // `user` is read only through gateKey, so ungated profile changes never re-run this.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authenticated, method, router, initialize, isOSS, gateKey]);

  useEffect(() => {
    check();
  }, [check]);

  // Once signed in, link an AWS Marketplace subscription the user launched
  // before signing in. The server accepts the code once, and only from an
  // Owner of the organization.
  useEffect(() => {
    if (!authenticated || !user || isWaitlistGated(user)) return;
    claimPendingAwsMarketplaceLink().then((outcome) => {
      if (outcome === "linked") {
        enqueueSnackbar("AWS Marketplace subscription linked.", {
          variant: "success",
        });
      } else if (outcome === "refused") {
        enqueueSnackbar(
          "Could not link the AWS Marketplace subscription. Sign in as an Owner of the organization and launch it again from AWS Marketplace.",
          { variant: "error" },
        );
      }
    });
  }, [authenticated, user, enqueueSnackbar]);

  // Handle initial-render redirect (get-started vs develop) — runs once
  // when user data first becomes available. The ad-platform signup
  // conversions for new OAuth/SSO users are disabled (see the imports above).
  useEffect(() => {
    // Skip redirect logic for standalone pages (e.g. MCP OAuth consent) and
    // the org-setup onboarding wizard so reloading on the org-name step does
    // not bounce owners to the dashboard before they submit their org name.
    const setupOrgPath = paths.auth?.jwt?.setup_org || "/auth/jwt/setup-org";
    if (
      window.location.pathname.startsWith("/mcp/") ||
      window.location.pathname === "/gateway/mcp/authorize" ||
      window.location.pathname === setupOrgPath
    ) {
      return;
    }
    if (!user) return;
    // check() owns routing for gated and org-setup-pending users; keep
    // initial-render and redirectUrl for after the grant.
    if (isWaitlistGated(user) || isOrgSetupPending(user)) return;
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
      const currentPathname = window.location.pathname;
      const isLandingRoute =
        currentPathname === "/" ||
        currentPathname === "/dashboard" ||
        currentPathname === "/dashboard/" ||
        currentPathname === "/dashboard/get-started";
      if (isLandingRoute) {
        // If user has an organization_role, they're already part of an org (invited or owner)
        // Skip onboarding and go straight to dashboard
        if (user?.organization_role) {
          router.replace(postLoginPath);
        } else {
          router.replace("/dashboard/get-started");
        }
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
    if (window.location.pathname === "/gateway/mcp/authorize") return;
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
