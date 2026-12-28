import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// Org billing settings cache key, soft alert threshold options, and writer
// mutation for POST /usage/update-billing-details/ (partial body).
// Readers use `useRawBillingSettings` so absent server fields are never
// masked with client-side placeholder defaults.

export const BILLING_SETTINGS_QUERY_KEY = ["billing-settings"];

export const ALERT_THRESHOLD_OPTIONS = [50, 80, 100];

export function useUpdateBillingSettings(options = {}) {
  const queryClient = useQueryClient();
  const url = endpoints?.stripe?.updateBillingDetails;
  return useMutation({
    mutationFn: (patch) => axios.post(url, patch),
    ...options,
    onSuccess: (res, patch, ctx) => {
      queryClient.setQueryData(BILLING_SETTINGS_QUERY_KEY, (prev) => {
        // The reply holds the new spend settings, or a message alone: the
        // settings that were read before stay, with what was sent.
        const result = {
          ...prev?.data?.result,
          ...patch,
          ...res?.data?.result,
        };
        return { ...prev, data: { ...prev?.data, result } };
      });
      queryClient.invalidateQueries({ queryKey: BILLING_SETTINGS_QUERY_KEY });
      options.onSuccess?.(res, patch, ctx);
    },
  });
}
