import React, { useEffect } from "react";
import { useNavigate } from "react-router-dom";

import { useAuthContext } from "src/auth/hooks";
import { LoadingScreen } from "src/components/loading-screen";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";

import {
  OMEGA_SWITCH,
  isOmegaConsoleEnabled,
  omegaConsoleSwitch,
} from "./flags";
import { GATEWAY_STATE, useGatewayProbeState } from "./gatewayProbe";
import { useConsoleAccess } from "./omega-access";
import { landingTarget } from "./post-login-landing";
import { PRODUCT, readLastProduct } from "./products";
import { OMEGA_PRODUCT } from "./rollout";
import { useOmegaProductStatus } from "./useOmegaProducts";

// The sign-in landing route (post-login-landing.js): navigates immediately to
// Future AGI (the default) or AI Gateway without waiting on Omega capabilities.
// Only when the signed-in user's remembered section is Omega Console does it
// wait for the gateway probe, workspace capabilities, and role access, then
// open Console Chat when admitted (or fail closed to Observe for Viewer/Operator,
// else Future AGI).
export default function PostLoginLanding() {
  const navigate = useNavigate();
  const { user, loading: authLoading } = useAuthContext() || {};
  const { isOSS, isLoading: modeLoading } = useDeploymentMode();
  const switchMode = omegaConsoleSwitch();
  const probe = useGatewayProbeState();
  const omegaEnabled = isOmegaConsoleEnabled();
  const probeReady =
    switchMode === OMEGA_SWITCH.ON || probe === GATEWAY_STATE.UP;
  const noGateway =
    probe === GATEWAY_STATE.SILENT ||
    probe === GATEWAY_STATE.SIGN_IN_EXPIRED ||
    probe === GATEWAY_STATE.DOWN ||
    (switchMode === OMEGA_SWITCH.AUTO && !probeReady);
  const status = useOmegaProductStatus(OMEGA_PRODUCT.CONSOLE);
  const { access: consoleAccess } = useConsoleAccess();
  const { isReady: orgReady } = useOrganization();
  const { isReady: wsReady } = useWorkspace();
  const accessSettled = Boolean(orgReady && wsReady);
  const lastProduct = readLastProduct(user?.id);
  const waitingForProbe =
    lastProduct === PRODUCT.OMEGA_CONSOLE &&
    switchMode === OMEGA_SWITCH.AUTO &&
    probe === GATEWAY_STATE.CHECKING;

  let target = null;
  if (!modeLoading && !authLoading && !waitingForProbe) {
    target = landingTarget(status, isOSS, {
      consoleAccess,
      accessSettled,
      lastProduct,
      omegaEnabled,
      noGateway,
    });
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
