import React, { useLayoutEffect, useMemo } from "react";
import { initGoogleAnalytics } from "src/utils/googleAnalytics";
import { setAnalyticsRoutes } from "src/utils/analyticsRouteRegistry";
import { registerPreloadRoutes } from "src/routes/preload";
import { useRoutes } from "react-router-dom";

import { appRoutes } from "./app-routes";
import { dashboardRoutes } from "./dashboard";
import { useAuthContext } from "src/auth/hooks";
import { SplashScreen } from "src/components/loading-screen";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  useDeploymentMode,
  usePostLoginPath,
} from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";
import { isValidationDone } from "src/sections/oss-first-run/ossFlowState";

// ----------------------------------------------------------------------

export default function Router() {
  const { user } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();
  const {
    isOSS,
    isSuccess: isDeploymentModeConfirmed,
    isLoading: isDeploymentModeLoading,
    isCloud,
  } = useDeploymentMode();
  const postLoginPath = usePostLoginPath();

  const dashboardRoutesArray = useMemo(
    () => dashboardRoutes(user, currentWorkspaceRole, { isCloud }),
    [user, currentWorkspaceRole, isCloud],
  );
  registerPreloadRoutes(dashboardRoutesArray);

  // Confirmed read required, or a failed probe sends cloud users to /setup.
  let rootTarget = postLoginPath;
  if (isDeploymentModeConfirmed && isOSS && !isValidationDone()) {
    rootTarget = paths.ossSetup;
  }

  // Stable between renders, so the GA binding below only rebinds when the
  // route tree actually changes.
  const routes = useMemo(
    () => appRoutes(rootTarget, dashboardRoutesArray),
    [rootTarget, dashboardRoutesArray],
  );
  const element = useRoutes(routes);

  // Publish exactly the tree useRoutes committed, before passive redirects.
  // Abandoned renders and the provisional deployment-mode tree never start GA.
  useLayoutEffect(() => {
    if (!isDeploymentModeLoading) return initGoogleAnalytics(routes);
    return undefined;
  }, [isDeploymentModeLoading, routes]);

  // PostHog reports pages by their template in this same committed tree
  // (until then, by the startup tree it was initialised with).
  useLayoutEffect(() => {
    if (!isDeploymentModeLoading) return setAnalyticsRoutes(routes);
    return undefined;
  }, [isDeploymentModeLoading, routes]);

  // Wait for deployment-mode resolution before rendering the route tree.
  // Otherwise the first render uses the hook's default (self-hosted), which
  // omits cloud routes (billing/pricing/etc.). Stripe Checkout redirects
  // back to /dashboard/settings/pricing?upgrade=success&session_id=... — if
  // that route isn't registered yet, the catch-all sends users to /404 and
  // the session_id is lost before PricingPage can confirm the upgrade.
  if (isDeploymentModeLoading) {
    return <SplashScreen />;
  }

  return element;
}
