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

/** The daily limits that the next save stores for `amount`, in words. */
export function nextLimitText(settings, amount, format = fCurrency) {
  const count = settings.next_daily_count_cap;
  // In whole cents: 40.1 * 3 is 120.30000000000001.
  const cap =
    settings.next_daily_amount_cap_usd ??
    (Math.round(Number(amount) * 100) * count) / 100;
  return dailyLimitText(count, cap, format);
}

/** Nobody could say which cards are saved: not the same as no saved card. */
export const cardsUnread = (settings) =>
  settings?.payment_method_unread === true;

/** The next due reload finds no card and turns itself off. */
export const chargedCardGone = (settings) =>
  settings?.enabled === false &&
  settings.last_failure_reason === "payment_method_removed";

/** The card the next save agrees to: {id, last4?}, or null without a card. */
export function nextCard(settings) {
  if (!settings) return null;
  if (settings.next_payment_method) return settings.next_payment_method;
  const id = settings.default_payment_method_id;
  return id ? { id } : null;
}
