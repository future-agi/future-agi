import React from "react";
import PropTypes from "prop-types";
import { useEffect, useCallback } from "react";

import { paths } from "src/routes/paths";

import { SplashScreen } from "src/components/loading-screen";

import { useAuthContext } from "../hooks";
import { useSearchParams } from "react-router-dom";
import { useRouter } from "src/routes/hooks";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { resolvePostLoginTarget } from "src/utils/postLoginTarget";

// ----------------------------------------------------------------------

export default function GuestGuard({ children }) {
  const { loading, startupWait, startupUnavailable } = useAuthContext();

  // A sign-in page stays usable while the start-up read waits after a 429 or
  // transient server outage.
  const hold = loading && !startupWait && !startupUnavailable;

  return <>{hold ? <SplashScreen /> : <Container> {children}</Container>}</>;
}

GuestGuard.propTypes = {
  children: PropTypes.node,
};

// ----------------------------------------------------------------------

function Container({ children }) {
  const router = useRouter();

  const [searchParams] = useSearchParams();
  const { isOSS } = useDeploymentMode();

  const returnTo =
    resolvePostLoginTarget(searchParams.get("returnTo"), { isOSS }) ||
    paths.dashboard.root;

  const { authenticated } = useAuthContext();

  const check = useCallback(() => {
    if (authenticated) {
      const pathname = window.location.pathname;
      const isExemptPath =
        pathname.startsWith("/auth/jwt/invitation/") ||
        pathname.startsWith("/auth/jwt/verify/") ||
        pathname.replace(/\/+$/, "") === "/auth/jwt/unlock-account" ||
        pathname === "/auth/jwt/setup-org" ||
        pathname === "/auth/jwt/waitlist" ||
        pathname === "/auth/jwt/org-removed";
      if (!isExemptPath) {
        router.replace(returnTo);
      }
    }
  }, [authenticated, returnTo, router]);

  useEffect(() => {
    check();
  }, [check]);

  return <>{children}</>;
}

Container.propTypes = {
  children: PropTypes.node,
};
