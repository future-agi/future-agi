import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { BILLING_SETTINGS_QUERY_KEY } from "src/hooks/use-billing-settings";

/**
 * The org billing settings exactly as the server sent them.
 *
 * Billing must never show a client-side placeholder as if it were the org's
 * own setting, so it reads the billing-settings cache entry without filling
 * absent fields. `data` is undefined until the reply arrives; an absent field
 * stays absent.
 */
export function useRawBillingSettings({ enabled = true } = {}) {
  const url = endpoints?.stripe?.getBillingDetails;
  return useQuery({
    queryKey: BILLING_SETTINGS_QUERY_KEY,
    queryFn: () => axios.get(url),
    // The billing details stand in both parts of the reply. When the server
    // cannot read the spend settings, it sends `billing_info` alone.
    select: (res) => ({ ...res?.data?.billing_info, ...res?.data?.result }),
    enabled: Boolean(enabled && url),
    meta: { errorHandled: true },
  });
}

/** A positive dollar amount the server sent, or null. */
export function positiveUsd(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : null;
}
