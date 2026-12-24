import { useQuery } from "@tanstack/react-query";

import { PLANS_QUERY_KEY } from "src/hooks/use-plans-and-addons";
import { useCapabilities } from "src/hooks/useCapabilities";
import axios, { endpoints } from "src/utils/axios";

import {
  DEFAULT_UNKNOWN_DEPLOYMENT_PLAN,
  SELF_HOSTED_DEPLOYMENT_PLAN,
  normalizeDeploymentPlan,
} from "./scalingTracing";

const SELF_HOSTED_MODES = new Set(["oss", "oss_locked", "enterprise"]);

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
 * Resolve the active workspace plan tier for deployment scaling limits.
 * An explicit plan override wins without issuing a network request; otherwise
 * shares the cached plans-and-addons query and fails safe to `"developer"`
 * when the plan is loading, unavailable, or unrecognized (matching server-side
 * replica cap enforcement instead of silently assuming `"team"`).
 * A self-hosted installation has no plans (the route is Cloud only), so it
 * asks for none and resolves to `"self_hosted"`: its engine sets the limit.
 */
export function useDeploymentPlan(overridePlan = null) {
  const endpoint = endpoints?.settings?.v2?.plansAndAddons;
  const trimmedOverride =
    typeof overridePlan === "string" ? overridePlan.trim() : "";
  const { data: capabilities } = useCapabilities({ enabled: !trimmedOverride });
  const isSelfHosted = SELF_HOSTED_MODES.has(capabilities?.display_mode);
  const shouldFetch = !trimmedOverride && !isSelfHosted && Boolean(endpoint);
  const { data } = useQuery({
    queryKey: PLANS_QUERY_KEY,
    queryFn: () => axios.get(endpoint),
    select: (res) => res?.data?.result ?? res?.data ?? null,
    enabled: shouldFetch,
    staleTime: 60_000,
    meta: { errorHandled: true },
  });
  if (!trimmedOverride && isSelfHosted) return SELF_HOSTED_DEPLOYMENT_PLAN;
  const rawPlan = trimmedOverride || extractWorkspacePlan(data);
  return normalizeDeploymentPlan(rawPlan, DEFAULT_UNKNOWN_DEPLOYMENT_PLAN);
}
