import { useContext } from "react";
import {
  QueryClient,
  QueryClientContext,
  useQuery,
} from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export const CAPABILITIES_QUERY_KEY = ["capabilities"];

const NOOP_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

/**
 * Canonical feature ids, mirrored from the backend capability registry
 * (`tfc/capabilities/registry.py`). Use these instead of bare string literals
 * so a typo is a build/lint error, not a feature that silently locks forever.
 */
export const CAPABILITY = Object.freeze({
  ERROR_FEED: "error_feed",
  FALCON_AI: "falcon_ai",
  TURING_MODELS: "turing_models",
  JEV_MODELS: "jev_models",
  PROTECT: "protect",
  VOICE_SIM: "voice_sim",
  AGENTIC_EVAL: "agentic_eval",
  SYNTHETIC_DATA: "synthetic_data",
  OPTIMIZATION: "optimization",
  INSTANT_EVAL: "instant_eval",
  INSIGHTS: "insights",
  FIX_MY_AGENT: "fix_my_agent",
  AUDIT_LOGS: "audit_logs",
  SCIM: "scim",
  PROJECT_RBAC: "project_rbac",
  CUSTOM_ROLES: "custom_roles",
  DATA_MASKING: "data_masking",
  EXTENDED_RETENTION: "extended_retention",
  CUSTOM_BRAND: "custom_brand",
  DEDICATED_SUPPORT: "dedicated_support",
});

export function useCapabilities() {
  return useQuery({
    queryKey: CAPABILITIES_QUERY_KEY,
    queryFn: () => axios.get(apiPath("/api/capabilities/")),
    select: (res) => res.data,
    staleTime: Infinity,
    retry: 1,
  });
}

/**
 * Is a single capability allowed for this deployment/org?
 * Backed by the same cached /api/capabilities/ query.
 *
 *   const { allowed, isLoading, isError } = useFeatureAllowed(CAPABILITY.TURING_MODELS);
 *
 * `isError` distinguishes a transient /api/capabilities/ failure from a real
 * denial so surfaces can show a neutral/retry state instead of an upsell.
 */
export function useFeatureAllowed(featureId) {
  const { data, isLoading, isError } = useCapabilities();
  return {
    allowed: data?.features?.[featureId]?.allowed === true,
    reasonCode: data?.features?.[featureId]?.reason_code ?? null,
    isLoading,
    isError,
  };
}

/**
 * Fail-closed "locked" view of a capability for gating UI.
 *
 *   const { locked, isLoading, isError } = useFeatureLocked(CAPABILITY.TURING_MODELS);
 *
 * `locked` is true while capabilities are still loading (fail closed — never
 * flash an entitled control during the fetch) and true on denial. Read
 * `isLoading`/`isError` to render a skeleton or neutral/retry state instead of
 * upsell copy when the answer isn't a real denial.
 */
export function useFeatureLocked(featureId) {
  const { allowed, reasonCode, isLoading, isError } =
    useFeatureAllowed(featureId);
  return {
    locked: isLoading || !allowed,
    reasonCode,
    isLoading,
    isError,
  };
}

/**
 * A confirmed denial: capabilities loaded, the fetch didn't fail, and the
 * feature isn't allowed. For marking an entry point that still opens (onto
 * its upgrade gate), so it never shows while loading or after a failed fetch.
 *
 *   const insightsDenied = useFeatureDenied(CAPABILITY.INSIGHTS);
 */
export function useFeatureDenied(featureId) {
  const { allowed, isLoading, isError } = useFeatureAllowed(featureId);
  return !isLoading && !isError && !allowed;
}

/**
 * Confirmed explicit denial (`features[featureId].allowed === false`), safe
 * even when mounted outside a QueryClientProvider (e.g. isolated unit tests).
 * Uses the shared QueryClient cache whenever present.
 */
export function useOptionalFeatureDenied(featureId) {
  const client = useContext(QueryClientContext);
  const { data, isLoading, isError } = useQuery(
    {
      queryKey: CAPABILITIES_QUERY_KEY,
      queryFn: () => axios.get(apiPath("/api/capabilities/")),
      select: (res) => res.data,
      staleTime: Infinity,
      retry: 1,
      enabled: Boolean(client),
    },
    client ?? NOOP_QUERY_CLIENT,
  );
  if (!client || isLoading || isError) {
    return false;
  }
  return data?.features?.[featureId]?.allowed === false;
}
