/**
 * Deployment mode hook — detects oss / ee / cloud from backend.
 *
 * Uses React Query cache (staleTime: Infinity) — fetches once, shared globally.
 * No Context/Provider needed.
 *
 * Usage:
 *   const { isOSS, isCloud, isEE } = useDeploymentMode();
 */

import { useQuery } from "@tanstack/react-query";
import { useAuthContext } from "src/auth/hooks";
import axios, { endpoints } from "src/utils/axios";
import { resolvePostLoginTarget } from "src/utils/postLoginTarget";
import { isOmegaConsoleEnabled } from "src/sections/omega/shell/flags";
import {
  readStoredRedirectUrl,
  resolveSectionLandingPath,
} from "src/sections/omega/shell/products";

// The one definition of the deployment-info entry: every observer of the key
// (this hook, useSdkUrls) caches the same response and reads it the same way.
export const deploymentInfoQueryOptions = () => ({
  queryKey: ["deployment-info"],
  queryFn: () => axios.get(endpoints.settings.v2.deploymentInfo),
  select: (res) => res.data?.result,
  staleTime: Infinity,
  retry: 1,
});

const KNOWN_DEPLOYMENT_MODES = ["cloud", "oss", "ee"];

export function useDeploymentMode() {
  const { data, isLoading, isSuccess, refetch } = useQuery(
    deploymentInfoQueryOptions(),
  );

  const mode = data?.mode || "oss";

  return {
    mode,
    hostUpdateStatus: data?.host_update_status === true,
    totalSpendBudgetsEnforced: data?.total_spend_budgets_enforced === true,
    budgetNoticesDelivered: data?.budget_notices_delivered === true,
    accountExists: data?.account_exists === true,
    publicSignupOpen: data?.public_signup_open === true,
    oauthProviders: {
      google: data?.oauth_providers?.google !== false,
      github: data?.oauth_providers?.github !== false,
    },
    isCloud: mode === "cloud",
    isOSS: mode === "oss",
    isEE: mode === "ee",
    isLoading,
    isSuccess,
    isConfirmed: isSuccess && KNOWN_DEPLOYMENT_MODES.includes(data?.mode),
    refetch,
  };
}

export function usePostLoginPath() {
  const { isOSS } = useDeploymentMode();
  const { user } = useAuthContext() || {};

  const stored = readStoredRedirectUrl();
  const returnTo = resolvePostLoginTarget(stored, { isOSS });
  if (returnTo) return returnTo;

  return resolveSectionLandingPath({
    isOSS,
    userId: user?.id,
    omegaEnabled: isOmegaConsoleEnabled(),
  });
}
