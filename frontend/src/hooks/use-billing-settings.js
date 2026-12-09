import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// Org billing settings shared by Billing (writer) and Usage summary (reader):
// monthly hard cap, soft alert thresholds, AI Gateway log storage mode,
// billing profile and add-ons. Served by GET /usage/get-billing-details/ and
// written with POST /usage/update-billing-details/ (partial body).

export const BILLING_SETTINGS_QUERY_KEY = ["billing-settings"];

export const LOG_STORAGE_MODES = Object.freeze({
  off: Object.freeze({
    key: "off",
    label: "Zero-Data-Retention",
    short: "ZDR OFF",
    rate: 0,
    rateLabel: "$0/req",
    description: "Unlogged passthrough. Aggregate counters only.",
  }),
  raw: Object.freeze({
    key: "raw",
    label: "Raw log storage",
    short: "Raw",
    rate: 0.5,
    rateLabel: "$0.50/GB",
    description: "Request & response payloads kept for your plan retention.",
  }),
  indexed: Object.freeze({
    key: "indexed",
    label: "Full trace & eval index",
    short: "Indexed",
    rate: 1,
    rateLabel: "$1.00/GB",
    description: "Promoted to Observe traces, searchable and eval-ready.",
  }),
});

export const LOG_STORAGE_MODE_LIST = [
  LOG_STORAGE_MODES.off,
  LOG_STORAGE_MODES.raw,
  LOG_STORAGE_MODES.indexed,
];

export const ALERT_THRESHOLD_OPTIONS = [50, 80, 100];

export const DEFAULT_BILLING_SETTINGS = Object.freeze({
  hard_cap_usd: 87,
  alert_thresholds: [50, 80, 100],
  log_storage_mode: "off",
  billing_email: "billing@futureagi.com",
  company_name: "Future AGI, Inc.",
  tax_id: "",
  address: "",
  addons: Object.freeze({ security_pack: false, concurrency_burst_packs: 0 }),
});

export function normalizeBillingSettings(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const mode = LOG_STORAGE_MODES[src.log_storage_mode]
    ? src.log_storage_mode
    : DEFAULT_BILLING_SETTINGS.log_storage_mode;
  const cap = Number(src.hard_cap_usd);
  return {
    ...DEFAULT_BILLING_SETTINGS,
    ...src,
    hard_cap_usd:
      Number.isFinite(cap) && cap > 0 ? cap : DEFAULT_BILLING_SETTINGS.hard_cap_usd,
    alert_thresholds: Array.isArray(src.alert_thresholds)
      ? src.alert_thresholds.map(Number).filter(Number.isFinite)
      : [...DEFAULT_BILLING_SETTINGS.alert_thresholds],
    log_storage_mode: mode,
    addons: { ...DEFAULT_BILLING_SETTINGS.addons, ...(src.addons || {}) },
  };
}

export function useBillingSettings({ enabled = true } = {}) {
  const url = endpoints?.stripe?.getBillingDetails;
  return useQuery({
    queryKey: BILLING_SETTINGS_QUERY_KEY,
    queryFn: () => axios.get(url),
    select: (res) => normalizeBillingSettings(res?.data?.result),
    enabled: Boolean(enabled && url),
    meta: { errorHandled: true },
  });
}

export function useUpdateBillingSettings(options = {}) {
  const queryClient = useQueryClient();
  const url = endpoints?.stripe?.updateBillingDetails;
  return useMutation({
    mutationFn: (patch) => axios.post(url, patch),
    ...options,
    onSuccess: (res, patch, ctx) => {
      queryClient.setQueryData(BILLING_SETTINGS_QUERY_KEY, (prev) => {
        const next = res?.data?.result;
        if (next) return { ...(prev || {}), data: { ...(prev?.data || {}), result: next } };
        const prevResult = prev?.data?.result || {};
        return { ...(prev || {}), data: { ...(prev?.data || {}), result: { ...prevResult, ...patch } } };
      });
      queryClient.invalidateQueries({ queryKey: BILLING_SETTINGS_QUERY_KEY });
      options.onSuccess?.(res, patch, ctx);
    },
  });
}
