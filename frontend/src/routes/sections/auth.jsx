/* eslint-disable react-refresh/only-export-components */

import React from "react";
import { Suspense } from "react";
import lazyWithRetry from "src/utils/lazyWithRetry";
import { Navigate, Outlet, useLocation } from "react-router-dom";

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
const loadJwtLoginPage = () => import("src/pages/auth/jwt/login");
const loadJwtRegisterPage = () => import("src/pages/auth/jwt/register");
const loadSetupOrgPage = () => import("src/sections/auth/jwt/setup-org");
const JwtLoginPage = lazyWithRetry(loadJwtLoginPage);
const JwtRegisterPage = lazyWithRetry(loadJwtRegisterPage);

// Preload the active auth page chunk in parallel with deployment-info and auth
// bootstrap so cold loads do not wait serially for the route chunk after boot.
export const preloadAuthRouteForPath = (pathname) => {
  if (pathname === "/auth/jwt/login") return loadJwtLoginPage();
  if (pathname === "/auth/jwt/register" || pathname === "/auth/signup")
    return loadJwtRegisterPage();
  if (pathname === "/auth/jwt/setup-org" || pathname === "/setup-org")
    return loadSetupOrgPage();
  return null;
};

if (typeof window !== "undefined") {
  preloadAuthRouteForPath(window.location?.pathname)?.catch(() => {});
}
const ForgetPassword = lazyWithRetry(
  () => import("src/pages/auth/jwt/forget-password"),
);
const ResetPassword = lazyWithRetry(
  () => import("src/pages/auth/jwt/reset-password"),
);
const UnlockAccount = lazyWithRetry(
  () => import("src/pages/auth/jwt/unlock-account"),
);
const SSOLogin = lazyWithRetry(() => import("src/sections/auth/jwt/sso-login"));
const SetupOrg = lazyWithRetry(loadSetupOrgPage);
const Waitlist = lazyWithRetry(
  () => import("src/sections/auth/jwt/waitlist-view"),
);
const OrgRemoved = lazyWithRetry(
  () => import("src/sections/auth/jwt/org-removed"),
);
const TwoFactorPage = lazyWithRetry(
  () => import("src/pages/auth/jwt/two-factor"),
);
const InviteAccepted = lazyWithRetry(
  () => import("src/sections/auth/jwt/invite-accepted"),
);
const InviteAcceptExisting = lazyWithRetry(
  () => import("src/sections/auth/jwt/invite-accept-existing"),
);

// ----------------------------------------------------------------------

// Static gate (HO S2 leak scan): other builds keep every auth page.
const PROTOTYPE_BUILD =
  import.meta.env.VITE_ENVIRONMENT === "local" &&
  import.meta.env.VITE_PROTOTYPE_MODE === "true";

/**
 * L7c g1 (switcher:logout): the prototype signs in with email and password
 * only (POST /accounts/token/ is mocked). Sign up, password reset and SSO
 * are not mocked, so their deep links land on sign-in instead.
 */
const protoSignIn = (element) =>
  PROTOTYPE_BUILD ? <Navigate to="/auth/jwt/login" replace /> : element;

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
      path: "invitation/accept-existing/:token",
      element: <InviteAcceptExisting />,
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
      element: protoSignIn(
        <AuthClassicLayout>
          <ForgetPassword />
        </AuthClassicLayout>,
      ),
    },
    {
      path: "verify/:uuid/:token",
      element: protoSignIn(
        <AuthClassicLayout>
          <ResetPassword />
        </AuthClassicLayout>,
      ),
    },
    {
      // The emailed sign-in unlock link (accounts/services/signin_unlock.py).
      path: "unlock-account",
      element: protoSignIn(<UnlockAccount />),
    },
    {
      path: "register",
      element: protoSignIn(
        <OssSetupGuard>
          <JwtRegisterPage />
        </OssSetupGuard>,
      ),
    },
    {
      path: "sso-sml",
      element: protoSignIn(
        <OssRestrictedGuard>
          <AuthClassicLayout>
            <SSOLogin />
          </AuthClassicLayout>
        </OssRestrictedGuard>,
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
      path: "waitlist",
      element: (
        <AuthClassicLayout>
          <AuthGuard>
            <Waitlist />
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

function SignupRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={`/auth/jwt/register${search}${hash}`} replace />;
}

export const authRoutes = [
  {
    path: "auth",
    children: [
      authJwt,
      {
        path: "signup",
        element: <SignupRedirect />,
      },
    ],
  },
];
