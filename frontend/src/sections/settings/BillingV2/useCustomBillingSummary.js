import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";

export const CUSTOM_BILLING_QUERY_KEY = ["custom-billing-summary"];

/**
 * Fetches the organization's custom billing contract, Mercury bank transfer
 * instructions, and category-scoped monthly credits from
 * `GET /usage/custom-billing/`.
 *
 * Gracefully degrades to `null` on 404/403/network errors so standard
 * self-serve orgs and mocked unit tests are never disrupted.
 */
export function useCustomBillingSummary(enabled = true) {
  return useQuery({
    queryKey: CUSTOM_BILLING_QUERY_KEY,
    queryFn: async () => {
      try {
        const res = await axios.get("/usage/custom-billing/");
        const payload = res?.data?.result ?? res?.data ?? null;
        if (!payload || typeof payload !== "object") return null;
        return {
          custom_contract: payload.custom_contract ?? null,
          scoped_credits: payload.scoped_credits ?? null,
        };
      } catch {
        return null;
      }
    },
    enabled: Boolean(enabled),
    staleTime: 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
}
