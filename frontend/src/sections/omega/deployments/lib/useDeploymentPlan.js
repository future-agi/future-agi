import { useQuery } from "@tanstack/react-query";

import { deploymentInfoQueryOptions } from "src/hooks/useDeploymentMode";
import { PLANS_QUERY_KEY } from "src/hooks/use-plans-and-addons";
import axios, { endpoints } from "src/utils/axios";

import {
  DEFAULT_UNKNOWN_DEPLOYMENT_PLAN,
  normalizeDeploymentPlan,
} from "./scalingTracing";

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
    data.tier ||
    null
  );
}

/**
 * The workspace's plan tier, for the replica limit, or null when there is no
 * answer: a self-hosted server has no plans, and a request can fail. No plan
 * is no reason to show the smallest plan's limit as the customer's own; the
 * server still applies its limits and says so. An unknown plan name counts as
 * the smallest plan. An explicit override wins without a network request.
 *
 * A server that says it is an open source install is not asked: it has no
 * plans, and the request would be answered with 404 each time. One that does not
 * say what it is, is asked.
 */
export function useDeploymentPlan(overridePlan = null) {
  const endpoint = endpoints?.settings?.v2?.plansAndAddons;
  const trimmedOverride =
    typeof overridePlan === "string" ? overridePlan.trim() : "";
  const shouldFetch = !trimmedOverride && Boolean(endpoint);
  const info = useQuery({
    ...deploymentInfoQueryOptions(),
    enabled: shouldFetch,
    meta: { errorHandled: true },
  });
  const { data } = useQuery({
    queryKey: PLANS_QUERY_KEY,
    queryFn: () => axios.get(endpoint),
    select: (res) => res?.data?.result ?? res?.data ?? null,
    enabled: shouldFetch && !info.isLoading && info.data?.mode !== "oss",
    staleTime: 60_000,
    meta: { errorHandled: true },
  });
  const rawPlan = trimmedOverride || extractWorkspacePlan(data);
  return rawPlan
    ? normalizeDeploymentPlan(rawPlan, DEFAULT_UNKNOWN_DEPLOYMENT_PLAN)
    : null;
}
