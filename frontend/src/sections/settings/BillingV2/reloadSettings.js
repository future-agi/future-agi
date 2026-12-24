// What cloud billing answers about automatic reload. The Billing page has two
// forms for the same reload, so both read this one answer: the card a reload
// charges, and the card and daily limits the next save would agree to.

import { useQuery } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";

import { getBillingV2Endpoint } from "./retentionConstants";

export const RELOAD_SETTINGS_KEY = ["v2-auto-reload"];
export const reloadSettingsEndpoint = () => getBillingV2Endpoint("autoReload");

export function useReloadSettings({ enabled = true } = {}) {
  return useQuery({
    queryKey: RELOAD_SETTINGS_KEY,
    queryFn: () => axios.get(reloadSettingsEndpoint()),
    select: (res) => res?.data?.result ?? null,
    enabled,
    retry: false,
    meta: { errorHandled: true },
  });
}

/**
 * "At most 3 reloads and $75 a day.", or "" while either is unknown. Each form
 * writes amounts in its own `format`.
 */
export function dailyLimitText(count, amountUsd, format = fCurrency) {
  if (!count || amountUsd == null) return "";
  return `At most ${count} ${count === 1 ? "reload" : "reloads"} and ${format(amountUsd)} a day.`;
}

/** The card the next save agrees to: {id, last4?}, or null without a card. */
export function nextCard(settings) {
  if (!settings) return null;
  if (settings.next_payment_method) return settings.next_payment_method;
  const id = settings.default_payment_method_id;
  return id ? { id } : null;
}
