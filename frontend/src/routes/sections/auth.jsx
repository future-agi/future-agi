/* eslint-disable react-refresh/only-export-components */

import React from "react";
import { Suspense } from "react";
import lazyWithRetry from "src/utils/lazyWithRetry";
import { Outlet } from "react-router-dom";

import {
  AuthGuard,
  GuestGuard,
  OssRestrictedGuard,
  OssSetupGuard,
} from "src/auth/guard";
import AuthClassicLayout from "src/layouts/auth/classic";

import { SplashScreen } from "src/components/loading-screen";

// ----------------------------------------------------------------------

// JWT
const JwtLoginPage = lazyWithRetry(() => import("src/pages/auth/jwt/login"));
const JwtRegisterPage = lazyWithRetry(
  () => import("src/pages/auth/jwt/register"),
);
const ForgetPassword = lazyWithRetry(
  () => import("src/pages/auth/jwt/forget-password"),
);
const ResetPassword = lazyWithRetry(
  () => import("src/pages/auth/jwt/reset-password"),
);
const SSOLogin = lazyWithRetry(() => import("src/sections/auth/jwt/sso-login"));
const SetupOrg = lazyWithRetry(() => import("src/sections/auth/jwt/setup-org"));
const OrgRemoved = lazyWithRetry(
  () => import("src/sections/auth/jwt/org-removed"),
);
const TwoFactorPage = lazyWithRetry(
  () => import("src/pages/auth/jwt/two-factor"),
);
const InviteAccepted = lazyWithRetry(
  () => import("src/sections/auth/jwt/invite-accepted"),
);

// Start downloading the sign-in or sign-up page code as soon as this module
// runs, while the deployment-info request, the user-info check and GuestGuard
// are still in progress; otherwise the download waits for all three. This only
// fetches the code: nothing renders, and the preload swallows its own error.
// It does not count as a hover preload, so index.html's vite:preloadError
// handler keeps its reload recovery while the preload runs, as it had when the
// real import was the first to fetch the page. A signed-in visitor already
// loads the page today, since GuestGuard renders it before redirecting. The one
// new case is register on a self-hosted install that OssSetupGuard sends to
// setup: the page's CSS loads, and its selectors are scoped to the auth page's
// own classes.
const EARLY_AUTH_PAGES = new Map([
  ["/auth/jwt/login", JwtLoginPage],
  ["/auth/jwt/register", JwtRegisterPage],
]);

export function preloadAuthPage(pathname) {
  if (typeof pathname !== "string") return;
  // The router matches paths case-insensitively.
  const path = pathname.toLowerCase().replace(/\/+$/, "");
  EARLY_AUTH_PAGES.get(path)?.preload({ countAsHover: false });
}

if (typeof window !== "undefined") preloadAuthPage(window.location?.pathname);

// ----------------------------------------------------------------------

const authJwt = {
  path: "jwt",
  element: (
    <GuestGuard>
      <Suspense fallback={<SplashScreen />}>
        <Outlet />
      </Suspense>
    </GuestGuard>
  ),
  children: [
    {
      path: "invitation/accept/:uuid/:token",
      element: (
        <AuthClassicLayout>
          <JwtLoginPage />
        </AuthClassicLayout>
      ),
    },
    {
      path: "invitation/set-password/:uuid/:token",
      element: <InviteAccepted />,
    },
    {
      // Deliberately not behind OssSetupGuard: completion is per-browser, so
      // guarding login would throw an existing user into the setup wizard.
      path: "login",
      element: (
        <AuthClassicLayout>
          <JwtLoginPage />
        </AuthClassicLayout>
      ),
    },
    {
      path: "forget-password",
      element: (
        <AuthClassicLayout>
          <ForgetPassword />
        </AuthClassicLayout>
      ),
    },
    {
      path: "verify/:uuid/:token",
      element: (
        <AuthClassicLayout>
          <ResetPassword />
        </AuthClassicLayout>
      ),
    },
    {
      path: "register",
      element: (
        <OssSetupGuard>
          <JwtRegisterPage />
        </OssSetupGuard>
      ),
    },
    {
      path: "sso-sml",
      element: (
        <OssRestrictedGuard>
          <AuthClassicLayout>
            <SSOLogin />
          </AuthClassicLayout>
        </OssRestrictedGuard>
      ),
    },
    {
      path: "setup-org",
      element: (
        <AuthClassicLayout>
          <AuthGuard>
            <SetupOrg />
          </AuthGuard>
        </AuthClassicLayout>
      ),
    },
    {
      path: "org-removed",
      element: (
        <AuthGuard>
          <OrgRemoved />
        </AuthGuard>
      ),
    },
    {
      path: "two-factor",
      element: (
        <AuthClassicLayout>
          <TwoFactorPage />
        </AuthClassicLayout>
      ),
    },
  ],
};

export const authRoutes = [
  {
    path: "auth",
    children: [authJwt],
  },
];
