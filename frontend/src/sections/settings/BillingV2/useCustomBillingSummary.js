import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { getBillingV2Endpoint, getHttpStatus } from "./retentionConstants";

export const CUSTOM_BILLING_QUERY_KEY = ["custom-billing-summary"];

/**
 * Fetches the organization's custom billing contract, bank transfer
 * instructions, and category-scoped monthly credits from the custom billing
 * endpoint (`endpoints.settings.v2.customBilling`).
 *
 * Returns `null` only on 404, 403, or 501 (standard self-serve orgs or when
 * the custom-billing backend is not deployed). Server 5xx and network errors
 * propagate so the UI can display an ErrorState with retry.
 */
export function useCustomBillingSummary(enabled = true) {
  const url = getBillingV2Endpoint("customBilling");
  return useQuery({
    queryKey: CUSTOM_BILLING_QUERY_KEY,
    queryFn: async () => {
      try {
        const res = await axios.get(url);
        const payload = res?.data?.result ?? res?.data ?? null;
        if (!payload || typeof payload !== "object") return null;
        return {
          custom_contract: payload.custom_contract ?? null,
          scoped_credits: payload.scoped_credits ?? null,
        };
      } catch (err) {
        const status = getHttpStatus(err);
        if (status === 404 || status === 403 || status === 501) {
          return null;
        }
        throw err;
      }
    },
    enabled: Boolean(enabled && url),
    staleTime: 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
}
