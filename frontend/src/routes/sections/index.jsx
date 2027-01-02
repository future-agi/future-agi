import React, { Suspense, useLayoutEffect, useMemo } from "react";
import { initGoogleAnalytics } from "src/utils/googleAnalytics";
import { setApiErrorPageRoutes } from "src/utils/apiErrorEvent";
import lazyWithRetry from "src/utils/lazyWithRetry";
import { registerPreloadRoutes } from "src/routes/preload";
import { Navigate, useLocation, useRoutes } from "react-router-dom";
import * as Sentry from "@sentry/react";

import { mainRoutes } from "./main";
import { authRoutes } from "./auth";
import { dashboardRoutes } from "./dashboard";
import { omegaStandaloneRoutes } from "./omega";
import { useAuthContext } from "src/auth/hooks";
import { AuthGuard } from "src/auth/guard";
import ServiceUnavailable from "src/auth/guard/service-unavailable";
import TooManyRequests from "src/auth/guard/too-many-requests";
import { SplashScreen } from "src/components/loading-screen";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  useDeploymentMode,
  usePostLoginPath,
} from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";
import { isValidationDone } from "src/sections/oss-first-run/ossFlowState";
import { readStoredRedirectUrl } from "src/sections/omega/shell/products";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import { useWhyExplainerRoute } from "src/sections/topics/why/whyExplainerFlag";
import { resolvePostLoginTarget } from "src/utils/postLoginTarget";

// Lets Sentry name page loads by route pattern rather than raw URL. Wrapped
// on first render, not at import: the wrapper needs Sentry.init (main.jsx) to
// have run, and main.jsx imports this module before calling it.
let useSentryRoutes;

const SOSLoginPage = lazyWithRetry(() => import("src/pages/SOSLoginPage"));
const OAuthConsent = lazyWithRetry(() => import("src/pages/mcp/OAuthConsent"));
const GatewayOAuthConsent = lazyWithRetry(
  () => import("src/pages/mcp/GatewayOAuthConsent"),
);
const SharedView = lazyWithRetry(() => import("src/pages/shared/SharedView"));
const SharedRunReport = lazyWithRetry(
  () => import("src/pages/shared/SharedRunReport"),
);
import { SHOW_UNRELEASED_PARTS } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";

const PROTOTYPE_BUILD =
  import.meta.env.VITE_ENVIRONMENT === "local" &&
  import.meta.env.VITE_PROTOTYPE_MODE === "true";
const ReviewLinkPage =
  PROTOTYPE_BUILD ||
  SHOW_UNRELEASED_PARTS ||
  madeRealSurfaceIds().has("dataset.collab.reviews")
    ? lazyWithRetry(() => import("src/pages/review-link/ReviewLinkPage"))
    : null;
const OssSetupView = lazyWithRetry(
  () => import("src/sections/oss-first-run/OssSetupView"),
);

function ConsoleAliasRedirect() {
  const location = useLocation();
  const suffix = location.pathname.replace(/^\/console/, "");
  return (
    <Navigate
      to={{
        pathname: `/dashboard/console${suffix}`,
        search: location.search,
        hash: location.hash,
      }}
      replace
    />
  );
}

// ----------------------------------------------------------------------

export default function Router() {
  const {
    user,
    authenticated,
    unauthenticated,
    loading: authLoading,
    startupWait,
    startupUnavailable,
    retryStartup,
    initialize,
  } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();
  const location = useLocation();
  const {
    isOSS,
    isSuccess: isDeploymentModeConfirmed,
    isLoading: isDeploymentModeLoading,
    isCloud,
  } = useDeploymentMode();
  const postLoginPath = usePostLoginPath();
  // The change explainer route exists only while its flag is on (or its
  // PostHog answer is still on the way).
  const whyExplainer = useWhyExplainerRoute();
  const { enabled: omegaEnabled, pending: omegaPending } = useOmegaConsole();

  const dashboardRoutesArray = useMemo(
    () =>
      dashboardRoutes(user, currentWorkspaceRole, {
        isCloud,
        whyExplainer,
        omega: { enabled: omegaEnabled, pending: omegaPending },
      }),
    [
      user,
      currentWorkspaceRole,
      isCloud,
      whyExplainer,
      omegaEnabled,
      omegaPending,
    ],
  );
  registerPreloadRoutes(dashboardRoutesArray);

  // Confirmed read required, or a failed probe sends cloud users to /setup.
  // Signed-in users already completed authentication and must go to the app.
  let rootTarget = postLoginPath;
  if (
    !authenticated &&
    isDeploymentModeConfirmed &&
    isOSS &&
    !isValidationDone()
  ) {
    rootTarget = paths.ossSetup;
  } else if (
    unauthenticated &&
    !resolvePostLoginTarget(readStoredRedirectUrl(), { isOSS })
  ) {
    // Signed-out visits to "/" go directly to sign-in instead of bouncing
    // through a default dashboard route that would synthesize a returnTo param
    // and override the user's remembered last-opened product section.
    rootTarget = paths.auth.jwt.login;
  }

  // Stable between renders, so the GA binding below only rebinds when the
  // route tree actually changes.
  const routes = useMemo(
    () => [
      {
        path: "/",
        element:
          authLoading && startupWait ? (
            <TooManyRequests waitMs={startupWait} />
          ) : authLoading && startupUnavailable ? (
            <ServiceUnavailable
              waitMs={startupUnavailable.waitMs}
              retrying={startupUnavailable.retrying}
              onRetry={retryStartup || initialize}
            />
          ) : omegaPending || Boolean(authLoading) ? (
            <SplashScreen />
          ) : (
            <Navigate to={rootTarget} replace />
          ),
      },
      {
        path: paths.ossSetup,
        element: (
          <Suspense fallback={<SplashScreen />}>
            <OssSetupView />
          </Suspense>
        ),
      },
      {
        path: "/sos",
        element: (
          <Suspense fallback={<SplashScreen />}>
            <SOSLoginPage />
          </Suspense>
        ),
      },
      {
        path: "/setup-org",
        element: <Navigate to={paths.auth.jwt.setup_org} replace />,
      },
      {
        path: "/console",
        element: <ConsoleAliasRedirect />,
      },
      {
        path: "/console/*",
        element: <ConsoleAliasRedirect />,
      },

      // MCP OAuth consent (standalone, no dashboard layout, requires auth)
      {
        path: "/mcp/authorize",
        element: (
          <AuthGuard>
            <Suspense fallback={<SplashScreen />}>
              <OAuthConsent />
            </Suspense>
          </AuthGuard>
        ),
      },

      // Gateway authorization server; distinct from the platform MCP flow.
      {
        path: "/gateway/mcp/authorize",
        element: (
          <AuthGuard>
            <Suspense fallback={<SplashScreen />}>
              <GatewayOAuthConsent />
            </Suspense>
          </AuthGuard>
        ),
      },

      // Auth routes
      ...authRoutes,

      // Standalone Omega routes
      ...omegaStandaloneRoutes({
        enabled: omegaEnabled,
        pending: omegaPending,
      }),

      // Dashboard routes
      ...dashboardRoutesArray,

      // Shared simulation run report (public — no dashboard layout, no auth guard)
      {
        path: "/shared/runs/:token",
        element: (
          <Suspense fallback={<SplashScreen />}>
            <SharedRunReport />
          </Suspense>
        ),
      },

      // Shared resource viewer (public — no dashboard layout, no auth guard)
      {
        path: "/shared/:token",
        element: (
          <Suspense fallback={<SplashScreen />}>
            <SharedView />
          </Suspense>
        ),
      },
      // Outside reviewer's capability link (public; launch claim required).
      ...(ReviewLinkPage
        ? [
            {
              path: "/review/:token",
              element: (
                <Suspense fallback={<SplashScreen />}>
                  <ReviewLinkPage />
                </Suspense>
              ),
            },
          ]
        : []),
      // CLI & TUI billing shortcuts
      {
        path: "/billing",
        element: <Navigate to="/dashboard/settings/billing" replace />,
      },
      {
        path: "/billing/credits",
        element: <Navigate to="/dashboard/settings/billing#credits" replace />,
      },
      {
        path: "/billing/subscribe",
        element: <Navigate to="/dashboard/settings/pricing" replace />,
      },

      // Main routes
      ...mainRoutes,

      // No match 404
      { path: "*", element: <Navigate to="/404" replace /> },
    ],
    [
      authLoading,
      startupWait,
      startupUnavailable,
      retryStartup,
      initialize,
      omegaPending,
      rootTarget,
      dashboardRoutesArray,
      omegaEnabled,
    ],
  );
  useSentryRoutes ??= Sentry.wrapUseRoutesV6(useRoutes);
  const element = useSentryRoutes(routes);

  // Publish exactly the tree useRoutes committed, before passive redirects.
  // Abandoned renders and the provisional deployment-mode tree never start GA.
  useLayoutEffect(() => {
    if (!isDeploymentModeLoading) return initGoogleAnalytics(routes);
    return undefined;
  }, [isDeploymentModeLoading, routes]);

  // API error events name the page by the committed tree's route templates.
  useLayoutEffect(() => {
    if (!isDeploymentModeLoading) return setApiErrorPageRoutes(routes);
    return undefined;
  }, [isDeploymentModeLoading, routes]);

  // Wait for deployment-mode resolution before rendering routes that depend on
  // cloud/OSS route registration (billing/pricing, root redirect, OSS setup).
  // Login is deliberately unguarded by OssSetupGuard and already handles
  // provisional deployment mode safely, so it paints without waiting on the API.
  // Sign-up waits in OssSetupGuard. Held here, the page would be taken away and
  // mounted anew at every failed answer, and would ask again each time.
  // Root startup 429/5xx recovery must also bypass this splash guard so
  // TooManyRequests / ServiceUnavailable still paint if deployment-info is slow
  // or failing at the same time.
  const isRootStartupRecovery =
    location.pathname === "/" &&
    Boolean(authLoading) &&
    Boolean(startupWait || startupUnavailable);
  if (
    isDeploymentModeLoading &&
    !isRootStartupRecovery &&
    location.pathname !== paths.auth.jwt.login &&
    location.pathname !== paths.auth.jwt.register &&
    location.pathname.replace(/\/+$/, "") !== "/auth/jwt/unlock-account"
  ) {
    return <SplashScreen />;
  }

  return element;
}
