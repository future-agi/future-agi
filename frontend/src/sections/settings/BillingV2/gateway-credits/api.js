// Reads and writes of the gateway's managed-credit ledger, on the existing
// /agentcc/managed-credits/* API (agentcc/urls_billing.py). No other billing
// API is involved. A build without the ledger answers 503 billing_unavailable
// with an explicit not-installed result (older builds used 501). Other 503
// failures also use that code; the summary caller must distinguish them.

import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";

import {
  answersDiffer,
  RELOAD_SETTINGS_KEY,
  withSavedReload,
} from "../reloadSettings";

const gw = endpoints.gateway;

export const creditKeys = {
  all: ["gateway-credits"],
  summary: ["gateway-credits", "summary"],
  settings: ["gateway-credits", "settings"],
  entries: (kind) => ["gateway-credits", "entries", kind || "all"],
  statement: (month) => ["gateway-credits", "statement", month],
};

const result = (res) => res.data?.result ?? null;

export function useGatewayCreditSummary({ enabled = true } = {}) {
  return useQuery({
    queryKey: creditKeys.summary,
    queryFn: () => axios.get(gw.managedCredits),
    select: result,
    enabled,
    retry: false,
    staleTime: 30_000,
    // Summary consumers handle absence or failure themselves. Billing keeps
    // its navigation and offers Retry for a failed read; neither that error
    // nor a confirmed missing ledger should also raise an app-wide toast.
    meta: { errorHandled: true },
  });
}

/**
 * Reads the summary again when the answer about reload says otherwise: that one
 * is read more often, and somebody else may have changed the reload meanwhile.
 */
export function useSummaryInStep(summary, reload) {
  const queryClient = useQueryClient();
  const differ = answersDiffer(reload, !!summary.auto_reload?.enabled);
  useEffect(() => {
    if (!differ) return;
    queryClient.invalidateQueries(
      { queryKey: creditKeys.summary },
      { cancelRefetch: false },
    );
  }, [differ, queryClient]);
}

export async function fetchCreditEntries({ kind, cursor, limit = 50 }) {
  const params = { limit };
  if (kind) params.kind = kind;
  if (cursor) params.cursor = cursor;
  const res = await axios.get(gw.managedCreditEntries, { params });
  return result(res) || { entries: [], next_cursor: null };
}

// errorHandled: the caller shows its own failed state, so no app-wide toast.
export function useCreditStatement(
  month,
  { enabled = true, errorHandled = false } = {},
) {
  return useQuery({
    queryKey: creditKeys.statement(month),
    queryFn: () => axios.get(gw.managedCreditStatement, { params: { month } }),
    select: result,
    enabled: enabled && !!month,
    retry: false,
    ...(errorHandled ? { meta: { errorHandled: true } } : {}),
  });
}

export function useSaveCreditSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body) => axios.put(gw.managedCreditSettings, body),
    onSuccess: (_res, body) => {
      // Until it is read again, the kept answer would still say why reload was
      // off before this save.
      queryClient.setQueryData(RELOAD_SETTINGS_KEY, (kept) =>
        withSavedReload(kept, body.auto_reload),
      );
      // The other form on the Billing page shows the same reload. Now, not after
      // the summary: a read that began before this save would put its old answer
      // back. Not returned: the answer to this save must not wait for that read.
      queryClient.invalidateQueries({ queryKey: RELOAD_SETTINGS_KEY });
      return queryClient.invalidateQueries({ queryKey: creditKeys.all });
    },
    // After a refusal the default card may be another one by now.
    onError: () => {
      queryClient.invalidateQueries({ queryKey: RELOAD_SETTINGS_KEY });
    },
  });
}

export function useStartCheckout() {
  return useMutation({
    mutationFn: (body) => axios.post(gw.managedCreditCheckout, body),
  });
}

export async function fetchCheckoutStatus(sessionId) {
  const res = await axios.get(gw.managedCreditCheckoutStatus(sessionId));
  return result(res);
}

/** A ledger CSV (entries or a month's statement), saved as a file. */
export async function downloadCreditCsv(kind, params, filename) {
  const url =
    kind === "statement" ? gw.managedCreditStatement : gw.managedCreditEntries;
  const res = await axios.get(url, {
    params: { ...params, format: "csv" },
    responseType: "blob",
  });
  const href = URL.createObjectURL(res.data);
  const link = document.createElement("a");
  link.href = href;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(href);
}
