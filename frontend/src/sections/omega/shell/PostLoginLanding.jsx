import React, { useEffect } from "react";
import { useNavigate } from "react-router-dom";

import { LoadingScreen } from "src/components/loading-screen";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";

import { GATEWAY_STATE, useGatewayProbeState } from "./gatewayProbe";
import { useConsoleAccess } from "./omega-access";
import { defaultLandingPath, landingTarget } from "./post-login-landing";
import { OMEGA_PRODUCT } from "./rollout";
import { useOmegaProductStatus } from "./useOmegaProducts";

// The sign-in landing route (post-login-landing.js): the host's loading screen
// until the workspace's capabilities answer, then Console Chat for a workspace
// admitted to the Console (unless the user is a Viewer, who cannot open Omega
// Console and is sent directly to Observe instead), else Future AGI's own
// landing page. That is also where a load that starts here goes when the
// gateway has not answered in time, runs nowhere, or stands behind a sign-in
// that has expired (gatewayProbe.js).
export default function PostLoginLanding() {
  const navigate = useNavigate();
  const { isOSS, isLoading: modeLoading } = useDeploymentMode();
  const probe = useGatewayProbeState();
  const noGateway =
    probe === GATEWAY_STATE.SILENT ||
    probe === GATEWAY_STATE.SIGN_IN_EXPIRED ||
    probe === GATEWAY_STATE.DOWN;
  const status = useOmegaProductStatus(OMEGA_PRODUCT.CONSOLE);
  const { access: consoleAccess } = useConsoleAccess();
  let target = null;
  if (!modeLoading) {
    target = noGateway
      ? defaultLandingPath(isOSS)
      : landingTarget(status, isOSS, { consoleAccess });
  }
  useEffect(() => {
    if (target === null) return;
    // The landing is done: the route it moves to has its own AuthGuard, whose
    // first-render redirect must not send this person back here.
    try {
      localStorage.setItem("initial-render", "done");
      localStorage.removeItem("redirectUrl");
    } catch {
      /* storage unavailable: the guard's redirect lands here again, once */
    }
    navigate(target, { replace: true });
  }, [navigate, target]);
  return <LoadingScreen sx={undefined} />;
}
