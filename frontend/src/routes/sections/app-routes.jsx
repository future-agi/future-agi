/* eslint-disable react-refresh/only-export-components */

import React, { Suspense } from "react";
import { Navigate } from "react-router-dom";
import lazyWithRetry from "src/utils/lazyWithRetry";
import { AuthGuard } from "src/auth/guard";
import { SplashScreen } from "src/components/loading-screen";
import SOSLoginPage from "src/pages/SOSLoginPage";
import { paths } from "src/routes/paths";

import { mainRoutes } from "./main";
import { authRoutes } from "./auth";
import { dashboardRoutes } from "./dashboard";

const OAuthConsent = lazyWithRetry(() => import("src/pages/mcp/OAuthConsent"));
const SharedView = lazyWithRetry(() => import("src/pages/shared/SharedView"));
const OssSetupView = lazyWithRetry(
  () => import("src/sections/oss-first-run/OssSetupView"),
);

// ----------------------------------------------------------------------

/**
 * The app's route tree: "/" redirects to rootTarget, and the dashboard routes
 * are the ones built for the current user and deployment mode.
 */
export function appRoutes(rootTarget, dashboardRoutesArray) {
  return [
    {
      path: "/",
      element: <Navigate to={rootTarget} replace />,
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
      element: <SOSLoginPage />,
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

    // Auth routes
    ...authRoutes,

    // Dashboard routes
    ...dashboardRoutesArray,

    // Shared resource viewer (public — no dashboard layout, no auth guard)
    {
      path: "/shared/:token",
      element: (
        <Suspense fallback={<SplashScreen />}>
          <SharedView />
        </Suspense>
      ),
    },

    // Main routes
    ...mainRoutes,

    // No match 404
    { path: "*", element: <Navigate to="/404" replace /> },
  ];
}

/**
 * Every route the app registers in any deployment mode, as an owner of an
 * organization with workspaces sees them (the widest tree: other users get a
 * subset). PostHog reports page addresses by the templates of this tree from
 * the moment it starts, until the Router commits its own tree once the
 * deployment mode is known.
 */
export function analyticsStartupRoutes() {
  return appRoutes(paths.dashboard.root, [
    ...dashboardRoutes(null, null, { isCloud: true }),
    ...dashboardRoutes(null, null, { isCloud: false }),
  ]);
}
