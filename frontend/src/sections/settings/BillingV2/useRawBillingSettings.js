import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { BILLING_SETTINGS_QUERY_KEY } from "src/hooks/use-billing-settings";

/**
 * The org billing settings exactly as the server sent them.
 *
 * `useBillingSettings` normalises the reply and fills absent fields with
 * defaults (a $87 hard cap, 50/80/100% alerts, a placeholder billing email).
 * Billing must never show a default as if it were the org's own setting, so
 * it reads the same cache entry (same key, same request) without filling
 * anything in. `data` is undefined until the reply arrives; an absent field
 * stays absent.
 */
export function useRawBillingSettings({ enabled = true } = {}) {
  const url = endpoints?.stripe?.getBillingDetails;
  return useQuery({
    queryKey: BILLING_SETTINGS_QUERY_KEY,
    queryFn: () => axios.get(url),
    select: (res) => {
      const result = res?.data?.result;
      return result && typeof result === "object" ? result : {};
    },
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
