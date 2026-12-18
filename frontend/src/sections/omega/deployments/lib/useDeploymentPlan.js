import { useQuery } from "@tanstack/react-query";

import { PLANS_QUERY_KEY } from "src/hooks/use-plans-and-addons";
import axios, { endpoints } from "src/utils/axios";

import { normalizeDeploymentPlan } from "./scalingTracing";

export function extractWorkspacePlan(data) {
  if (!data || typeof data !== "object") return null;
  const tiers = Array.isArray(data.tiers) ? data.tiers : [];
  const currentTier = tiers.find((item) => item?.is_current === true);
  if (currentTier?.key) return currentTier.key;
  return (
    data.plan_v2 ||
    data.planV2 ||
    data.current_plan ||
    data.currentPlan ||
    data.plan ||
    data.plan_tier ||
    data.planTier ||
    null
  );
}

/**
 * Resolve the active workspace plan tier for deployment scaling limits.
 * An explicit plan override wins without issuing a network request; otherwise
 * shares the cached plans-and-addons query and falls back to `"team"`.
 */
export function useDeploymentPlan(overridePlan = null) {
  const endpoint = endpoints?.settings?.v2?.plansAndAddons;
  const shouldFetch = !overridePlan && Boolean(endpoint);
  const { data } = useQuery({
    queryKey: PLANS_QUERY_KEY,
    queryFn: () => axios.get(endpoint),
    select: (res) => res?.data?.result ?? res?.data ?? null,
    enabled: shouldFetch,
    staleTime: 60_000,
    meta: { errorHandled: true },
  });
  const rawPlan = overridePlan || extractWorkspacePlan(data);
  return normalizeDeploymentPlan(rawPlan, "team");
}
